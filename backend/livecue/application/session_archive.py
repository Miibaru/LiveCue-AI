"""Purpose-specific opt-in and final revision fence for caller-worker storage.

Generation validator is trusted composition code, never a document/model value.
Without one, raw generation cannot be saved as a review draft.
"""

from dataclasses import dataclass, field
from threading import RLock
from uuid import uuid4

from ..providers.contracts import Cancellation, Identity, TranscriptEvent, bounded_text
from ..storage.session_content import ArchiveRecord, EvidenceRef
from ..storage.protected_session import ProtectedSessionStore as SessionContentStore
from ..storage.sqlite_policy import StorageUnavailable
from ..storage.protected_backup import BackupUnavailable, write_backup


class ArchiveDenied(Exception):pass


@dataclass(frozen=True)
class StorageChoice:
    transcripts: bool = False
    drafts: bool = False

    def __post_init__(self):
        if type(self.transcripts) is not bool or type(self.drafts) is not bool:raise ValueError('Explicit boolean choice required')


@dataclass(frozen=True)
class ValidatedDraft:
    body: str = field(repr=False)
    evidence: tuple[EvidenceRef, ...] = ()


@dataclass(frozen=True)
class SaveTicket:
    nonce: str
    identity: Identity
    kind: str
    choice_revision: int


class SessionArchive:
    MAX_TICKETS = 4096

    def __init__(self, session, path, *, generation_validator=None, path_guard=None):
        if path_guard is not None and not callable(path_guard):raise ValueError('Trusted path guard required')
        self._session = session;self._path = path;self._validator = generation_validator
        self._path_guard=path_guard
        self._choice = StorageChoice();self._revision = 1;self._tickets = {};self._used = set()
        self._lock = RLock();self._store = None;self._closed = False;self._failed = False

    @property
    def choice(self):
        with self._lock:return self._choice

    def set_choice(self, choice, *, user_confirmed=False):
        if type(choice) is not StorageChoice or user_confirmed is not True:raise ArchiveDenied('storage_choice_requires_user_action')
        with self._lock:
            self._ready()
            if choice != self._choice:
                self._choice = choice;self._revision += 1
                self._tickets.clear();self._used.clear()
            return self._revision

    def _ready(self):
        if self._closed or self._failed:raise ArchiveDenied('archive_unavailable')

    def _guard_path(self):
        if self._path_guard is not None:
            try:self._path_guard()
            except Exception:
                self._failed=True;raise ArchiveDenied('archive_directory_unverified') from None

    def _allowed(self, kind):
        return (kind == 'final_transcript' and self._choice.transcripts
                or kind == 'review_draft' and self._choice.drafts)

    def reserve(self, kind, identity):
        with self._lock:
            self._ready()
            if not self._allowed(kind):raise ArchiveDenied('storage_not_selected')
            if type(identity) is not Identity or not self._session.is_current(identity):raise ArchiveDenied('stale_result')
            if len(self._tickets) >= self.MAX_TICKETS:raise ArchiveDenied('storage_request_limit')
            if any(t.kind == kind and t.identity.request_id == identity.request_id for t in self._tickets.values()):raise ArchiveDenied('duplicate_result')
            ticket = SaveTicket(uuid4().hex, identity, kind, self._revision)
            self._tickets[ticket.nonce] = ticket
            return ticket

    def save_transcript(self, ticket, event, cancellation):
        if type(event) is not TranscriptEvent or event.is_final is not True:
            raise ArchiveDenied('final_transcript_required')
        return self._save(ticket, 'final_transcript', event.text, (), event.revision, event.segment_id, cancellation)

    def save_generation(self, ticket, raw, cancellation):
        # Validation may block; never hold consent/session locks while parsing.
        with self._lock:
            self._check(ticket, 'review_draft')
        if not bounded_text(raw, 16384):raise ArchiveDenied('invalid_grounded_draft')
        if not callable(self._validator):raise ArchiveDenied('grounding_validator_required')
        try:
            draft = self._validator(ticket.identity, raw)
            if type(draft) is not ValidatedDraft:raise ValueError()
        except Exception:raise ArchiveDenied('invalid_grounded_draft') from None
        return self._save(ticket, 'review_draft', draft.body, draft.evidence, 1, ticket.identity.request_id, cancellation)

    def _check(self, ticket, kind):
        self._ready()
        if (type(ticket) is not SaveTicket or self._tickets.get(ticket.nonce) is not ticket
                or ticket.nonce in self._used
                or ticket.kind != kind or ticket.choice_revision != self._revision or not self._allowed(kind)):
            raise ArchiveDenied('invalid_or_revoked_save_ticket')

    def _save(self, ticket, kind, body, evidence, revision, source_id, cancellation):
        if type(cancellation) is not Cancellation:raise ArchiveDenied('cancellation_required')
        with self._lock:
            self._check(ticket, kind)
            try:record = ArchiveRecord(ticket.nonce, ticket.identity, kind, revision, source_id, body, evidence)
            except Exception:raise ArchiveDenied('invalid_archive_record') from None
            def commit():
                self._guard_path()
                if self._store is None:self._store = SessionContentStore(self._path, create=True)
                def before_commit():
                    self._check(ticket,kind);self._guard_path()
                    return not cancellation.cancelled and self._session.is_current(ticket.identity)
                self._store.append(record,before_commit=before_commit)
            try:
                if not self._session.commit_if_current(ticket.identity, cancellation, commit):
                    raise ArchiveDenied('cancelled_or_stale')
            except StorageUnavailable:
                self._failed = True;raise ArchiveDenied('archive_write_failed') from None
            finally:
                # Tombstone retained until choice changes/close; no automatic retry.
                self._used.add(ticket.nonce)
            return record.entry_id

    def read_saved(self, *, user_confirmed=False):
        if user_confirmed is not True:raise ArchiveDenied('read_requires_user_action')
        with self._lock:
            self._ready()
            try:
                self._guard_path()
                if self._store is None:self._store = SessionContentStore(self._path, create=False)
                return self._store.read_session(self._session.snapshot().session_id)
            except StorageUnavailable:raise ArchiveDenied('archive_read_failed') from None

    def delete_saved(self, kinds=frozenset({'final_transcript','review_draft'}), *, user_confirmed=False):
        if user_confirmed is not True:raise ArchiveDenied('delete_requires_user_action')
        if type(kinds) is not frozenset or not kinds or not kinds <= {'final_transcript','review_draft'}:
            raise ArchiveDenied('invalid_delete_scope')
        with self._lock:
            self._ready()
            # Deletion revokes pending saves before touching disk, even on failure.
            self._choice=StorageChoice();self._revision+=1;self._tickets.clear();self._used.clear()
            try:
                self._guard_path()
                if self._store is None:self._store=SessionContentStore(self._path,create=False)
                return self._store.delete_session(self._session.snapshot().session_id,kinds)
            except StorageUnavailable:
                self._failed=True;raise ArchiveDenied('archive_delete_failed') from None

    def backup_saved(self, destination, *, user_confirmed=False):
        if user_confirmed is not True:raise ArchiveDenied('backup_requires_user_action')
        # Same lock fences deletion against the explicitly selected snapshot.
        with self._lock:
            self._ready()
            try:
                records=self.read_saved(user_confirmed=True)
                return write_backup(records,self._session.snapshot().session_id,destination,user_confirmed=True)
            except (StorageUnavailable,BackupUnavailable):raise ArchiveDenied('archive_backup_failed') from None

    def close(self):
        with self._lock:
            self._closed = True;self._tickets.clear();self._used.clear();self._choice = StorageChoice()
            if self._store is not None:self._store.close()
